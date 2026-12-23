import type { Run, TaskSpec } from "./api"

const clock = new Intl.DateTimeFormat("zh-TW", {
  month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hourCycle: "h23",
})
const number = new Intl.NumberFormat("zh-TW", { maximumFractionDigits: 2 })

export function stamp(value?: string | null, year = false) {
  if (!value) return "—"
  const date = new Date(value)
  return (year ? date.getFullYear() + "/" : "") + clock.format(date)
}

export function money(value: number | string | bigint | null) {
  if (value == null) return "—"
  // Even safe integer cents can round incorrectly after floating-point division.
  const minor = BigInt(value)
  const sign = minor < 0n ? "-" : ""
  const abs = minor < 0n ? -minor : minor
  const cents = abs % 100n
  return sign + number.format(abs / 100n) + (cents ? "." + cents.toString().padStart(2, "0") : "")
}

export function fareMode(spec: TaskSpec) {
  if (spec.mode === "detail") return "明細票價"
  return spec.live_calendar ? "即時日曆參考價" : "日曆參考價"
}

export function firstDay(spec: TaskSpec) {
  if (spec.start_date) return spec.start_date
  return taskToday(spec.timezone)
}

const dayFormatters = new Map<string, Intl.DateTimeFormat>()
const MAX_FORMATTERS = 64

export function taskToday(timezone: string, at = new Date()) {
  // The server may know timezone names that the browser's Intl does not.
  try {
    let formatter = dayFormatters.get(timezone)
    if (!formatter) {
      formatter = new Intl.DateTimeFormat("sv-SE", { timeZone: timezone })
      if (dayFormatters.size >= MAX_FORMATTERS) {
        const oldest = dayFormatters.keys().next().value
        if (oldest !== undefined) dayFormatters.delete(oldest)
      }
      dayFormatters.set(timezone, formatter)
    }
    return formatter.format(at)
  } catch (error) {
    if (error instanceof RangeError) return null
    throw error
  }
}

export function addDays(day: string, delta: number) {
  const date = new Date(day)
  date.setUTCDate(date.getUTCDate() + delta)
  const year = date.getUTCFullYear()
  return year >= 1 && year <= 9999 ? date.toISOString().slice(0,10) : null
}

export const status: Record<string, string> = {
  queued: "排隊中", running: "執行中", succeeded: "成功", empty: "無票",
  partial: "部分完成", scope_gap: "航程缺價", failed: "失敗", cancelled: "已取消", interrupted: "中斷",
  config_error: "設定錯誤", pending: "待傳送", sending: "傳送中", sent: "已送達",
  retry: "等待重試", sold_out: "售完", blank: "空白", not_loaded: "未載入",
  missing: "缺漏", error: "錯誤", stale: "過期", unknown: "未知",
}

export const channelNames: Record<string, string> = {
  email: "Email", telegram: "Telegram", line: "LINE",
}

export function active(run?: Run) {
  return run?.status === "running" || run?.status === "queued"
}

export function runLabel(run: Run) {
  return active(run) && run.cancel_requested ? "取消中" : status[run.status]
}

export const baselineLabels = {
  previous:"上次有效查價", notified:"上次通知價", low:"歷史最低價", observation_mean:"觀察期平均價",
}

export function rules(spec: TaskSpec) {
  const options = spec.rules
  if (options) {
    const triggers = [
      spec.notify_first && "首次有價",
      spec.target_price_minor && "目標 TWD " + money(spec.target_price_minor),
      spec.history_low && ("歷史新低" + (options.low_drop_minor ? "至少降 TWD " + money(options.low_drop_minor) : "")),
      spec.min_drop_minor && "降價 TWD " + money(spec.min_drop_minor),
      spec.relative_drop_pct && "降幅 " + spec.relative_drop_pct + "%",
      spec.range_lowest && "區間最低",
    ].filter(Boolean)
    return [
      spec.best_fare ? "跨來源最低價" : spec.sources.length === 1 ? "單一來源" : "各來源獨立",
      triggers.join(options.mode === "and" ? " 且 " : " 或 ") || (!spec.daily_summary && "僅記錄票價"),
      (spec.min_drop_minor || spec.relative_drop_pct) && "基準為" + baselineLabels[options.baseline],
      spec.daily_summary && "每日摘要 " + options.summary_time + "（" + spec.timezone + "）",
      spec.observe && (spec.observe_until ? "觀察至 " + stamp(spec.observe_until,true) + "（瀏覽器時間）" : "自動觀察期"),
      spec.pair_with && "每日配對摘要",
    ].filter(Boolean).join(" · ")
  }
  if (spec.best_fare) return [
    "跨來源最低價 · 首次與歷史新低",
    spec.observe && (spec.observe_until ? "觀察至 " + stamp(spec.observe_until,true) + "（瀏覽器時間）" : "自動觀察期"),
    spec.pair_with && "每日配對摘要",
  ].filter(Boolean).join(" · ")
  return [
    spec.target_price_minor && "目標 TWD " + money(spec.target_price_minor),
    spec.history_low && "歷史新低",
    spec.min_drop_minor && "降價 TWD " + money(spec.min_drop_minor),
    spec.relative_drop_pct && "降幅 " + spec.relative_drop_pct + "%",
    spec.range_lowest && "區間最低",
    spec.daily_summary && "每日摘要",
  ].filter(Boolean).join("、") || "僅記錄票價"
}

export function intervalLabel(minutes:number) {
  if (minutes === 1440) return "每天"
  if (minutes % 1440 === 0) return "每 " + minutes / 1440 + " 天"
  if (minutes === 60) return "每小時"
  if (minutes % 60 === 0) return "每 " + minutes / 60 + " 小時"
  return "每 " + minutes + " 分鐘"
}
