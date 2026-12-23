import { localMinute } from "./schedule"

export function replayTime(value: string) {
  const time = new Date(value)
  if (!Number.isFinite(time.getTime()) || time.getFullYear() > 9999 || time.getUTCFullYear() > 9999 || time.getUTCFullYear() < 1) return
  if (localMinute(time.toISOString()) !== value) return
  // Date chooses the first occurrence. The next day's offset reveals the
  // alternative occurrence, including non-hour and large backward shifts.
  const tomorrow = new Date(time.getTime() + 86400000)
  const shift = tomorrow.getTimezoneOffset() - time.getTimezoneOffset()
  if (shift > 0 && localMinute(new Date(time.getTime() + shift * 60000).toISOString()) === value) return
  return time.toISOString()
}
