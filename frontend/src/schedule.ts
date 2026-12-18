import type { Task, TaskSpec } from "./api"
import { stamp, taskToday } from "./format"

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
  { spec, next_run_at }: Pick<Task, "spec" | "next_run_at">,
  now = new Date(),
) {
  if (expired(spec, now)) return "出發日已過"
  if (!spec.enabled) return "排程已停用"
  const parsed = parseDate(next_run_at)
  return parsed && !expired(spec, parsed)
    ? "下次 " + stamp(parsed.toISOString(), true)
    : "無後續排程"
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
    return "儲存後即可排程。"
  }
  const changed = spec.interval_minutes !== old.interval_minutes
  const due = changed
    ? new Date(now.getTime() + spec.interval_minutes * 60000)
    : slot
  if (!due || expired(spec, due)) return "無後續排程，出發日結束前仍可手動執行。"
  const rule = changed ? `儲存後 ${spec.interval_minutes} 分鐘，約` : "保留原排程"
  return `${rule} ${stamp(due.toISOString(), true)}（瀏覽器時間）。`
}
