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

export function best(rows: CalendarRow[]) {
  return rows.reduce<CalendarRow | undefined>((low, row) =>
    row.complete && row.price_minor !== null && row.price_minor < (low?.price_minor ?? Infinity) ? row : low, undefined)
}

export function dayInfo(rows: CalendarRow[], sources: number) {
  const amount = best(rows)?.price_minor
  const incomplete = rows.length < sources || rows.some(row => !row.complete)
  const candidate = rows.find(row => row.price_minor !== null)
  const label = amount != null ? money(amount)
    : candidate ? money(candidate.price_minor)
      : rows.length && rows.every(row => row.status === rows[0].status) ? status[rows[0].status] : "—"
  return { amount, label: rows.length && incomplete ? label + "*" : label }
}

export function booking(origin: string, destination: string, date: string) {
  const formatted = date.split("-").reverse().join("%2F")
  return "https://flight.eztravel.com.tw/tickets-oneway-" + origin.toLowerCase() + "-" +
    destination.toLowerCase() + "/?outbounddate=" + formatted
}
