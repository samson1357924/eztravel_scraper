import type { Task, TaskSpec } from "./api"
import { stamp, taskToday } from "./format"

export const minInterval = {calendar:60, detail:5}
export const maxInterval = 525600

export function validInterval(mode: TaskSpec["mode"], minutes: number) {
  return Number.isInteger(minutes) && minutes >= minInterval[mode] && minutes <= maxInterval
}

export function validJitterBounds(scheduleRatio: number, scheduleCap: number, requestMin: number, requestMax: number) {
  return Number.isFinite(scheduleRatio) && scheduleRatio >= 0 && scheduleRatio <= 0.25 &&
    Number.isFinite(scheduleCap) && scheduleCap >= 0 && scheduleCap <= 3600 &&
    Number.isFinite(requestMin) && requestMin >= 1 && requestMin <= 60 &&
    Number.isFinite(requestMax) && requestMax >= requestMin && requestMax <= 60
}

type Schedule = Pick<TaskSpec, "timezone" | "end_date" | "enabled" | "interval_minutes">

export function expired(spec: Schedule, at = new Date()) {
  if (!spec.end_date) return false
  const day = taskToday(spec.timezone, at)
  return day !== null && day > spec.end_date
}

export function parseDate(iso?: string | null): Date | null {
  if (!iso) return null
  const ms = Date.parse(iso)
  return Number.isNaN(ms) ? null : new Date(ms)
}

export function scheduleLabel(
  { spec, next_run_at, initial_due_at }: Pick<Task, "spec" | "next_run_at" | "initial_due_at">,
  now = new Date(),
) {
  if (expired(spec, now)) return "出發日已過"
  if (!spec.enabled) return "排程已停用"
  const parsed = parseDate(next_run_at)
  const window = spec.promotion
  // The API serializes both UTC instants identically. Date would drop microseconds.
  const initial = initial_due_at != null && initial_due_at === next_run_at
  if (!initial && parsed && window && Date.parse(window.start_at) <= parsed.getTime() &&
      parsed.getTime() < Date.parse(window.end_at) && Date.parse(window.end_at) <= now.getTime()) {
    return "促銷已結束，待背景服務核對排程"
  }
  if (!parsed || expired(spec, parsed)) return "無後續排程"
  const precise = (at: Date) => new Intl.DateTimeFormat("zh-TW", {
    year:"numeric", month:"2-digit", day:"2-digit", hour:"2-digit", minute:"2-digit", second:"2-digit", hourCycle:"h23",
  }).format(at)
  const original = stamp(parsed.toISOString(), true)
  if (!spec.schedule_jitter_enabled) return "下次 " + original
  if (initial) {
    const floor = spec.mode === "calendar" ? "60" : "5"
    return `首輪免偏移，仍受最短間隔限制（${floor} 分鐘）；原訂 ${precise(parsed)}`
  }
  const promotion = spec.promotion
  const promotionSlot = !!promotion && parsed.getTime() >= Date.parse(promotion.start_at) &&
    parsed.getTime() < Date.parse(promotion.end_at)
  const interval = promotionSlot ? promotion!.interval_minutes : spec.interval_minutes
  const width = Math.min(interval * 60 * spec.schedule_jitter_ratio, spec.schedule_jitter_max_seconds) * 1000
  const start = precise(new Date(parsed.getTime() - width))
  const end = precise(new Date(parsed.getTime() + width))
  return `下次原訂 ${precise(parsed)}；可能時間 ${start}～${end}${promotionSlot ? "（促銷期間實際範圍可能較窄）" : ""}`
}

// Mirror the store's update precedence. The server uses its own save timestamp.
export function schedulePreview(spec: Schedule, task?: Task, now = new Date()) {
  if (!taskToday(spec.timezone, now)) return "請確認任務時區。"
  if (expired(spec, now)) return "出發日已過，無法排程或手動執行。"
  if (!spec.enabled) return "排程已停用，仍可手動執行。"
  const old = task?.spec
  if (old && !taskToday(old.timezone, now)) return "請於儲存後確認下次排程。"
  const rawDue = task?.next_run_at
  const parsed = parseDate(rawDue)
  const corruptDue = rawDue != null && parsed === null
  const slot = parsed && old && !expired(old, parsed) ? parsed : null
  if (
    !old ||
    !old.enabled ||
    expired(old, now) ||
    corruptDue ||
    (!slot &&
      (!old.end_date ||
        !spec.end_date ||
        spec.end_date > old.end_date ||
        old.timezone !== spec.timezone))
  ) {
    return "儲存後即可排程；首輪免偏移，仍受最短間隔限制。"
  }
  const changed = spec.interval_minutes !== old.interval_minutes
  const due = changed
    ? new Date(now.getTime() + spec.interval_minutes * 60000)
    : slot
  if (!due || expired(spec, due)) return "無後續排程，出發日結束前仍可手動執行。"
  const rule = changed ? `儲存後 ${spec.interval_minutes} 分鐘，約` : "保留原排程"
  return `${rule} ${stamp(due.toISOString(), true)}（瀏覽器時間）。`
}

// The editor accepts browser-local minutes. The API always receives an instant.
export function localMinute(iso?: string | null) {
  const at = parseDate(iso)
  if (!at) return ""
  return new Date(at.getTime() - at.getTimezoneOffset()*60000).toISOString().slice(0,16)
}

export function observationEstimate(start: string, timezone: string, created: Date) {
  const today = taskToday(timezone,created)
  if (!today || !start) return null
  // Resolve midnight in the task zone, including offsets across DST changes.
  const formatter = new Intl.DateTimeFormat("sv-SE", {
    timeZone:timezone, dateStyle:"short", timeStyle:"medium", hourCycle:"h23",
  })
  const target = Date.parse(start)
  if (!Number.isFinite(target)) return null
  let midnight = target
  for (let i=0; i<3; i++) {
    const local = formatter.format(midnight).replace(" ","T")
    const delta = target - Date.parse(local + "Z")
    if (!Number.isFinite(delta)) return null
    if (!delta) break
    midnight += delta
  }
  const days = (midnight - created.getTime()) / 86400000
  return Number.isFinite(days) ? Math.max(0,Math.min(7,Math.round(days/10))) : null
}
