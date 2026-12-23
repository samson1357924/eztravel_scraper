import { localMinute } from "./schedule"

export function replayTime(value: string) {
  const time = new Date(value)
  if (!Number.isFinite(time.getTime()) || time.getFullYear() > 9999) return
  if (localMinute(time.toISOString()) !== value) return
  for (const minutes of [30, 45, 60, 90, 120]) {
    const ms = minutes * 60000
    const earlier = new Date(time.getTime() - ms)
    const later = new Date(time.getTime() + ms)
    if (localMinute(earlier.toISOString()) === value || localMinute(later.toISOString()) === value) return
  }
  return time.toISOString()
}
