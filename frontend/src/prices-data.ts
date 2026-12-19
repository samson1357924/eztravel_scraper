import type { CalendarRow } from "./api"
import { money, status } from "./format"

export function monthStart(day: string) {
  return day.slice(0,7) + "-01"
}

export function shiftMonth(month: string, delta: number) {
  const result = new Date(monthStart(month))
  result.setUTCMonth(result.getUTCMonth() + delta)
  const year = result.getUTCFullYear()
  return year >= 1 && year <= 9999 ? result.toISOString().slice(0,10) : null
}

export function monthDays(month: string) {
  const last = new Date(monthStart(month))
  last.setUTCMonth(last.getUTCMonth() + 1, 0)
  return Array.from({length: last.getUTCDate()}, (_, i) => month.slice(0,8) + String(i + 1).padStart(2,"0"))
}

export const CLOCK_SKEW_MS = 60_000

export function hasObservation(row: CalendarRow) {
  // Missing days may carry the time of a failed run or a local scan.
  return row.status !== "missing" && !row.id.startsWith("missing:")
}

export function isStale(row: CalendarRow, intervalMinutes: number, now = Date.now()) {
  if (!hasObservation(row)) return false
  const age = now - Date.parse(row.observed_at)
  const minutes = row.mode === "calendar" ? 7 * 24 * 60 : intervalMinutes
  return row.status === "stale" || !(age >= -CLOCK_SKEW_MS && age <= minutes * 60000)
}

export function groupDays(rows: CalendarRow[]) {
  const days = new Map<string, CalendarRow[]>()
  for (const row of rows) {
    const group = days.get(row.departure_date) ?? []
    group.push(row)
    days.set(row.departure_date, group)
  }
  return days
}

export function calendarView(rows: CalendarRow[], intervalMinutes: number, today: string | null, now = Date.now()) {
  const days = new Map<string, CalendarRow[]>()
  let updated: string | null = null
  let stale = 0
  const current = rows.map(row => {
    if (hasObservation(row) && Date.parse(row.observed_at) <= now + CLOCK_SKEW_MS &&
        (!updated || Date.parse(row.observed_at) > Date.parse(updated))) updated = row.observed_at
    const past = Boolean(today && row.departure_date < today)
    const expired = !past && isStale(row, intervalMinutes, now)
    if (expired) stale++
    // Only the calendar projection changes. Preserve the raw row for History.
    const item: CalendarRow = expired ? {...row, status:"stale", complete:false, price_minor:null} : row
    const group = days.get(row.departure_date) ?? []
    group.push(item)
    days.set(row.departure_date,group)
    return item
  })
  const low = today ? best(current.filter(row => row.departure_date >= today)) : undefined
  return {days, rows: current, updated, stale, low}
}

function incompleteDay(rows: CalendarRow[], sources: number) {
  return new Set(rows.map(row => row.source)).size !== sources || rows.some(row => !row.complete)
}

export function hasCoverageGap(days: Map<string, CalendarRow[]>, start: string, end: string, sources: number) {
  const expected = (Date.parse(end) - Date.parse(start)) / 86400000 + 1
  return days.size !== expected || [...days.values()].some(rows => incompleteDay(rows, sources))
}

export function best(rows: CalendarRow[]) {
  return rows.reduce<CalendarRow | undefined>((low, row) =>
    row.complete && row.price_minor !== null &&
    (low?.price_minor == null || BigInt(row.price_minor) < BigInt(low.price_minor)) ? row : low, undefined)
}

export function dayInfo(rows: CalendarRow[], sources: number) {
  const amount = best(rows)?.price_minor
  const incomplete = incompleteDay(rows, sources)
  const candidate = rows.find(row => row.price_minor !== null)
  const label = amount != null ? money(amount)
    : candidate ? money(candidate.price_minor)
      : rows.some(row => row.status === "stale") ? status.stale
      : rows.length && rows.every(row => row.status === rows[0].status) ? status[rows[0].status] : "—"
  return { amount, label: rows.length && incomplete ? label + "*" : label }
}

export function booking(origin: string, destination: string, date: string, directOnly = false) {
  const formatted = date.split("-").reverse().join("%2F")
  return "https://flight.eztravel.com.tw/tickets-oneway-" + origin.toLowerCase() + "-" +
    destination.toLowerCase() + "/?outbounddate=" + formatted + (directOnly ? "&direct=true&adults=1&cabintype=any" : "&direct=false&adults=1&cabintype=any")
}

export function currentComparison(row: CalendarRow, interval: number, today: string | null, now = Date.now()) {
  if (!today || row.departure_date < today || !row.complete || row.status !== "price" ||
      row.price_minor === null || !hasObservation(row) || isStale(row, interval, now)) return null
  const current = "目前 " + money(row.price_minor)
  if (row.low_minor === null) return current + " · 尚無歷史基準"
  const gap = BigInt(row.price_minor) - BigInt(row.low_minor)
  return current + " · " + (gap === 0n ? "持平歷史最低" :
    gap > 0n ? "比歷史最低高 " + money(gap) : "比歷史最低低 " + money(-gap))
}
