function formatter(zone: string) {
  if (!zone || /^[+-]/.test(zone)) return null
  try {
    return new Intl.DateTimeFormat("en-GB", {
      timeZone:zone, year:"numeric", month:"2-digit", day:"2-digit",
      hour:"2-digit", minute:"2-digit", second:"2-digit", hourCycle:"h23",
    })
  } catch {
    return null
  }
}

function wallTime(format: Intl.DateTimeFormat, ms: number) {
  const parts = Object.fromEntries(format.formatToParts(ms).map(p => [p.type, p.value]))
  return parts.year.padStart(4,"0") + "-" + parts.month + "-" + parts.day
    + "T" + parts.hour + ":" + parts.minute + ":" + parts.second
}

function validMinute(local: string) {
  if (!/^\d{4}-\d\d-\d\dT\d\d:\d\d$/.test(local) || local.startsWith("0000")) return false
  const ms = Date.parse(local + "Z")
  return Number.isFinite(ms) && new Date(ms).toISOString().slice(0,16) === local
}

export function promotionMinute(iso: string, zone: string): string {
  if (!validMinute(iso.slice(0,16)) || !/^(?::[0-5]\d(?:\.\d+)?)?(?:Z|[+-]\d\d:\d\d)$/.test(iso.slice(16))) return ""
  const ms = Date.parse(iso)
  const format = formatter(zone)
  return format && Number.isFinite(ms) ? wallTime(format, ms).slice(0,16) : ""
}

export function promotionInstant(local: string, zone: string, original?: string): string | null {
  if (!validMinute(local)) return null
  if (original && promotionMinute(original, zone) === local) {
    // Keep the original fold and any precision beyond JavaScript milliseconds.
    const fraction = original.match(/\.\d+/)?.[0]
    const utc = new Date(original).toISOString()
    return fraction ? utc.replace(/\.\d+/, fraction) : utc
  }
  const format = formatter(zone)
  if (!format) return null

  // Probe both sides of a possible clock change. Each distinct offset must
  // round-trip to the requested wall time. Gaps give zero matches, folds two.
  const target = Date.parse(local + "Z")
  const day = 86400000
  const matches = new Set<number>()
  for (const probe of [target - day, target, target + day]) {
    const offset = Date.parse(wallTime(format, probe) + "Z") - probe
    const candidate = target - offset
    if (Number.isFinite(candidate) && wallTime(format, candidate) === local + ":00") {
      matches.add(candidate)
    }
  }
  return matches.size === 1 ? new Date([...matches][0]).toISOString() : null
}
