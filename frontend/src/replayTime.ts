import { localMinute } from "./schedule"

export function replayTime(value: string) {
  const time = new Date(value)
  if (!Number.isFinite(time.getTime()) || time.getFullYear() > 9999) return
  if (localMinute(time.toISOString()) !== value) return
  const base = time.getTime()
  // Probe in 15-minute steps to catch DST/local-offset ambiguities, including
  // rare large transitions (e.g. 180 minutes), without a small fixed list.
  for (let minutes = 15; minutes <= 240; minutes += 15) {
    const ms = minutes * 60000
    if (localMinute(new Date(base - ms).toISOString()) === value) return
    if (localMinute(new Date(base + ms).toISOString()) === value) return
  }
  return time.toISOString()
}
